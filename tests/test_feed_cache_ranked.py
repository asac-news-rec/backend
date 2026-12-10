"""집계 순위 첫 페이지의 공통 캐시·버전·커서·개인 상태를 검증합니다."""

from datetime import timedelta
from unittest.mock import Mock

import pytest

from app import repository
from app.services import feed

RANKING_TYPES = ("popular", "likes", "trending")


def page(client, sort_by, **conditions):
    response = client.post("/v1/news/feed", json={"sort_by": sort_by, **conditions})
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("sort_by", RANKING_TYPES)
def test_public_ranked_query_matches_existing_query(
    postgres_connection, ranked_feed_articles, sort_by,
):
    original, more = repository.fetch_ranked_news(
        postgres_connection, "reader", sort_by, category="스포츠", subcategory="축구",
        snapshot_at=ranked_feed_articles,
    )
    public, public_more = repository.fetch_public_ranked_news(
        postgres_connection, sort_by, category="스포츠", subcategory="축구",
        snapshot_at=ranked_feed_articles,
    )
    assert public == [{key: value for key, value in row.items() if key != "is_liked"} for row in original]
    assert public_more == more
    assert repository.fetch_latest_ranking_snapshot(postgres_connection) == ranked_feed_articles


@pytest.mark.parametrize("sort_by", RANKING_TYPES)
def test_ranked_hit_reuses_public_data_but_refreshes_reader_and_impressions(
    cached_postgres_client, postgres_connection, ranked_feed_articles, monkeypatch, sort_by,
):
    common = Mock(wraps=feed.fetch_public_ranked_news)
    versions = Mock(wraps=feed.fetch_latest_ranking_snapshot)
    monkeypatch.setattr(feed, "fetch_public_ranked_news", common)
    monkeypatch.setattr(feed, "fetch_latest_ranking_snapshot", versions)
    reader = cached_postgres_client.post("/v1/user/anonymous").json()["reader_id"]
    first = page(cached_postgres_client, sort_by)
    article_id = first["items"][0]["article_id"]
    repository.set_like(postgres_connection, reader, article_id, True)
    second = page(cached_postgres_client, sort_by)
    cached_postgres_client.cookies.clear()
    other_reader = cached_postgres_client.post("/v1/user/anonymous").json()["reader_id"]
    third = page(cached_postgres_client, sort_by)

    assert reader != other_reader
    assert [body["items"][0]["is_liked"] for body in (first, second, third)] == [False, True, False]
    assert common.call_count == 1
    assert versions.call_count == 3
    assert len({body["request_id"] for body in (first, second, third)}) == 3
    exposure_ids = [item["impression_id"] for body in (first, second, third) for item in body["items"]]
    assert len(exposure_ids) == len(set(exposure_ids)) == 60
    assert all(item["score"] is None and item["model_version"] is None for item in second["items"])
    saved = postgres_connection.execute(
        "SELECT impression_id::text AS id, reader_id, request_id::text AS request_id, score, model_version FROM public.news_impressions"
    ).fetchall()
    assert {row["id"] for row in saved} == set(exposure_ids)
    assert all(row["score"] is None and row["model_version"] is None for row in saved)
    assert {row["reader_id"] for row in saved if row["request_id"] == third["request_id"]} == {other_reader}


def test_latest_and_three_rankings_do_not_share_cache_entries(
    cached_postgres_client, ranked_feed_articles, monkeypatch,
):
    latest = Mock(wraps=feed.fetch_public_news)
    ranked = Mock(wraps=feed.fetch_public_ranked_news)
    monkeypatch.setattr(feed, "fetch_public_news", latest)
    monkeypatch.setattr(feed, "fetch_public_ranked_news", ranked)
    for _ in range(2):
        for sort_by, expected in (
            ("latest", "ranked-1"), ("popular", "ranked-1"),
            ("likes", "ranked-60"), ("trending", "ranked-2"),
        ):
            assert page(cached_postgres_client, sort_by)["items"][0]["article_id"] == expected
    assert latest.call_count == 1
    assert ranked.call_count == 3


@pytest.mark.parametrize("sort_by", RANKING_TYPES)
def test_new_version_is_used_before_ttl_but_existing_cursor_keeps_old_version(
    cached_postgres_client, postgres_connection, ranked_feed_articles, monkeypatch, sort_by,
):
    common = Mock(wraps=feed.fetch_public_ranked_news)
    monkeypatch.setattr(feed, "fetch_public_ranked_news", common)
    first = page(cached_postgres_client, sort_by)
    cursor = first["next_cursor"]
    expected, _ = repository.fetch_ranked_news(
        postgres_connection, "reader", sort_by,
        snapshot_at=ranked_feed_articles, after_rank=cursor["rank_position"],
    )
    new_stamp = ranked_feed_articles + timedelta(minutes=5)
    new_id = "ranked-1" if sort_by == "likes" else "ranked-60"
    postgres_connection.execute("INSERT INTO public.news_ranking_snapshots(snapshot_at) VALUES (%s)", (new_stamp,))
    postgres_connection.execute(
        "INSERT INTO public.news_rankings(snapshot_at, ranking_type, article_id, rank_position, score) VALUES (%s, %s, %s, 1, 999)",
        (new_stamp, sort_by, new_id),
    )

    refreshed = page(cached_postgres_client, sort_by)
    assert [item["article_id"] for item in refreshed["items"]] == [new_id]
    assert refreshed["next_cursor"] is None
    assert page(cached_postgres_client, sort_by)["items"][0]["article_id"] == new_id
    following = page(cached_postgres_client, sort_by, cursor=cursor)
    assert [item["article_id"] for item in following["items"]] == [row["article_id"] for row in expected]
    assert following["next_cursor"]["snapshot_at"] == cursor["snapshot_at"]
    assert [item["position"] for item in following["items"]] == list(range(21, 41))
    assert common.call_count == 2


@pytest.mark.parametrize("sort_by", RANKING_TYPES)
def test_empty_new_version_does_not_return_cached_old_results(
    cached_postgres_client, postgres_connection, ranked_feed_articles, monkeypatch, sort_by,
):
    common = Mock(wraps=feed.fetch_public_ranked_news)
    monkeypatch.setattr(feed, "fetch_public_ranked_news", common)
    assert page(cached_postgres_client, sort_by)["items"]
    postgres_connection.execute(
        "INSERT INTO public.news_ranking_snapshots(snapshot_at) VALUES (%s)",
        (ranked_feed_articles + timedelta(minutes=5),),
    )
    for _ in range(2):
        result = page(cached_postgres_client, sort_by)
        assert result["items"] == []
        assert result["next_cursor"] is None
    assert common.call_count == 2


@pytest.mark.parametrize("sort_by", RANKING_TYPES)
def test_missing_version_preserves_503_and_expired_cursor_410(
    cached_postgres_client, postgres_connection, ranked_feed_articles, sort_by,
):
    first = page(cached_postgres_client, sort_by)
    postgres_connection.execute(
        "DELETE FROM public.news_ranking_snapshots WHERE snapshot_at = %s", (ranked_feed_articles,),
    )
    expired = cached_postgres_client.post("/v1/news/feed", json={"sort_by": sort_by, "cursor": first["next_cursor"]})
    assert expired.status_code == 410
    unavailable = cached_postgres_client.post("/v1/news/feed", json={"sort_by": sort_by})
    assert unavailable.status_code == 503
    assert unavailable.json() == {"detail": "사용할 수 있는 집계 순위가 아직 없습니다."}


@pytest.mark.parametrize("sort_by", RANKING_TYPES)
def test_first_page_without_any_snapshot_does_not_fall_back_to_latest(cached_postgres_client, sort_by):
    response = cached_postgres_client.post("/v1/news/feed", json={"sort_by": sort_by})
    assert response.status_code == 503


@pytest.mark.parametrize("sort_by", RANKING_TYPES)
def test_filtered_cursor_uses_stored_rank_and_cache_keys_include_filters(
    cached_postgres_client, postgres_connection, ranked_feed_articles, monkeypatch, sort_by,
):
    common = Mock(wraps=feed.fetch_public_ranked_news)
    monkeypatch.setattr(feed, "fetch_public_ranked_news", common)
    conditions = {"category": "스포츠", "subcategory": "축구"}
    expected, _ = repository.fetch_ranked_news(
        postgres_connection, "reader", sort_by, **conditions, snapshot_at=ranked_feed_articles,
    )
    first = page(cached_postgres_client, sort_by, **conditions)
    assert first["next_cursor"]["rank_position"] == expected[-1]["rank_position"]
    assert [item["article_id"] for item in first["items"]] == [row["article_id"] for row in expected]
    assert first["next_cursor"]["returned_count"] == 20
    page(cached_postgres_client, sort_by, **conditions)
    assert common.call_count == 1
    other = page(cached_postgres_client, sort_by, category="기술", subcategory="AI")
    assert all(item["category"] == "기술" for item in other["items"])
    assert common.call_count == 2
    following = page(cached_postgres_client, sort_by, **conditions, cursor=first["next_cursor"])
    assert len(following["items"]) == 10
    assert [item["position"] for item in following["items"]] == list(range(21, 31))
    assert following["next_cursor"] is None


@pytest.mark.parametrize("sort_by", RANKING_TYPES)
def test_deleted_article_refreshes_cached_ranking_with_same_version(
    cached_postgres_client, postgres_connection, ranked_feed_articles, sort_by,
):
    first = page(cached_postgres_client, sort_by)
    missing_id = first["items"][0]["article_id"]
    postgres_connection.execute("DELETE FROM public.news_articles WHERE id = %s", (missing_id,))
    refreshed = page(cached_postgres_client, sort_by)
    assert missing_id not in {item["article_id"] for item in refreshed["items"]}
    assert len(refreshed["items"]) == 20
    assert refreshed["next_cursor"]["snapshot_at"] == first["next_cursor"]["snapshot_at"]
    assert refreshed["next_cursor"]["rank_position"] == 21


def test_unchanged_snapshot_article_metadata_refreshes_at_ttl(
    cached_postgres_client, postgres_connection, ranked_feed_articles, cache_clock,
):
    first = page(cached_postgres_client, "popular")
    article_id = first["items"][0]["article_id"]
    postgres_connection.execute("UPDATE public.news_articles SET title = '수정된 제목' WHERE id = %s", (article_id,))
    assert page(cached_postgres_client, "popular")["items"][0]["title"] == first["items"][0]["title"]
    cache_clock[0] = 30
    assert page(cached_postgres_client, "popular")["items"][0]["title"] == "수정된 제목"


def test_public_ranked_query_rejects_snapshot_deleted_after_selection(postgres_connection, ranked_feed_articles):
    selected = repository.fetch_latest_ranking_snapshot(postgres_connection)
    postgres_connection.execute("DELETE FROM public.news_ranking_snapshots WHERE snapshot_at = %s", (selected,))
    with pytest.raises(LookupError):
        repository.fetch_public_ranked_news(postgres_connection, "popular", snapshot_at=selected)
