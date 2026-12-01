"""FastAPI 엔드포인트 테스트."""

from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from uuid import UUID

import psycopg
import pytest
from itsdangerous import TimestampSigner

from tests.helpers import insert_articles


# ---------- /health ----------

def test_health_ok(client, fake_db):
    fake_db.set(results=[{"ok": 1}])
    res = client.get("/health")
    assert res.status_code == 200
    assert res.json() == {"status": "ok", "database": 1}


def test_health_returns_503_when_db_down(client, fake_db):
    fake_db.fail_connect()
    res = client.get("/health")
    assert res.status_code == 503


# ---------- /v1/news/feed ----------

@pytest.fixture
def feed_page_articles(postgres_connection):
    newest = datetime(2026, 11, 10, tzinfo=timezone.utc)
    insert_articles(postgres_connection, [
        (f"a{i}", f"제목 {i}", "경제", "증권", newest - timedelta(minutes=i - 1))
        for i in range(1, 26)
    ])


def test_feed_first_page_has_next_cursor(postgres_client, feed_page_articles):
    res = postgres_client.post("/v1/news/feed", json={})

    assert res.status_code == 200
    body = res.json()
    assert [item["article_id"] for item in body["items"]] == [
        f"a{i}" for i in range(1, 21)
    ]
    cursor = body["next_cursor"]
    assert cursor["article_id"] == "a20"
    assert datetime.fromisoformat(cursor["published_at"]) == datetime.fromisoformat(
        body["items"][-1]["published_at"]
    )
    assert cursor["returned_count"] == 20
    assert [item["position"] for item in body["items"]] == list(range(1, 21))
    UUID(body["request_id"])
    assert len({item["impression_id"] for item in body["items"]}) == 20


def test_feed_continues_after_newer_article_is_inserted(
    postgres_client, feed_page_articles, postgres_connection,
):
    first = postgres_client.post("/v1/news/feed", json={})
    assert first.status_code == 200
    cursor = first.json()["next_cursor"]

    insert_articles(postgres_connection, [
        ("new", "새 최신 기사", "경제", "증권", datetime(2026, 11, 11, tzinfo=timezone.utc)),
    ])
    res = postgres_client.post("/v1/news/feed", json={"cursor": cursor})

    assert res.status_code == 200
    body = res.json()
    assert [item["article_id"] for item in body["items"]] == [
        f"a{i}" for i in range(21, 26)
    ]
    assert body["next_cursor"] is None
    assert [item["position"] for item in body["items"]] == [21, 22, 23, 24, 25]


def test_feed_filters_articles(postgres_client, feed_filter_articles):
    res = postgres_client.post(
        "/v1/news/feed",
        json={"category": "경제", "subcategory": "증권"},
    )

    assert res.status_code == 200
    body = res.json()
    assert [item["article_id"] for item in body["items"]] == ["stock-new", "stock-old"]
    assert body["next_cursor"] is None


def test_feed_saves_returned_impressions(
    postgres_client, postgres_connection, feed_page_articles,
):
    reader = postgres_client.post("/v1/user/anonymous")
    assert reader.status_code == 200
    reader_id = reader.json()["reader_id"]

    response = postgres_client.post("/v1/news/feed", json={})
    assert response.status_code == 200
    body = response.json()

    with postgres_connection.cursor() as cur:
        cur.execute(
            """
            SELECT impression_id, request_id, reader_id, article_id, position, served_at
            FROM public.news_impressions
            WHERE request_id = %s
            ORDER BY position
            """,
            (body["request_id"],),
        )
        rows = cur.fetchall()

    assert len(rows) == len(body["items"]) == 20
    for row, item in zip(rows, body["items"], strict=True):
        assert str(row["impression_id"]) == item["impression_id"]
        assert str(row["request_id"]) == body["request_id"]
        assert row["reader_id"] == reader_id
        assert row["article_id"] == item["article_id"]
        assert row["position"] == item["position"]
        assert row["served_at"] == datetime.fromisoformat(body["served_at"])


def test_feed_returns_503_when_impression_save_fails(
    postgres_client, feed_page_articles, monkeypatch,
):
    monkeypatch.setattr(
        "app.main.save_news_impressions",
        Mock(side_effect=psycopg.OperationalError("테스트용 로그 저장 실패")),
    )

    response = postgres_client.post("/v1/news/feed", json={})

    assert response.status_code == 503
    assert response.json() == {"detail": "뉴스 전송내역 저장에 실패하였습니다."}


def test_feed_returns_503_on_db_error(reader_client, fake_db):
    fake_db.set(error=psycopg.OperationalError("boom"))
    res = reader_client.post("/v1/news/feed", json={})
    assert res.status_code == 503


def test_feed_rejects_invalid_body(reader_client):
    cursor = {"published_at": "2026-11-10T09:00:00Z", "article_id": "a20", "returned_count": 20}
    for invalid in (
        {**cursor, "published_at": "2026-11-10T09:00:00"},
        {**cursor, "article_id": ""},
        {**cursor, "returned_count": -1},
    ):
        res = reader_client.post("/v1/news/feed", json={"cursor": invalid})
        assert res.status_code == 422
    assert reader_client.post("/v1/news/feed").status_code == 422


@pytest.fixture
def ranked_feed_articles(postgres_connection):
    snapshot_at = datetime(2026, 11, 30, 4, tzinfo=timezone.utc)
    insert_articles(postgres_connection, [
        (
            f"ranked-{i}", f"순위 기사 {i}",
            "스포츠" if i % 2 else "기술",
            "축구" if i % 2 else "AI",
            snapshot_at - timedelta(minutes=i),
        )
        for i in range(1, 61)
    ])
    article_orders = {
        "popular": list(range(1, 61)),
        "likes": list(range(60, 0, -1)),
        "trending": list(range(2, 61, 2)) + list(range(1, 61, 2)),
    }
    with postgres_connection.cursor() as cur:
        cur.execute(
            "INSERT INTO public.news_ranking_snapshots(snapshot_at) VALUES (%s)",
            (snapshot_at,),
        )
        for ranking_type, article_ids in article_orders.items():
            cur.executemany(
                """
                INSERT INTO public.news_rankings (
                    snapshot_at, ranking_type, article_id, rank_position, score
                )
                VALUES (%s, %s, %s, %s, %s)
                """,
                [
                    (snapshot_at, ranking_type, f"ranked-{article_id}", rank, 500 - rank)
                    for rank, article_id in enumerate(article_ids, start=1)
                ],
            )
    return snapshot_at


@pytest.mark.parametrize("sort_by, first_article", [
    ("popular", "ranked-1"),
    ("likes", "ranked-60"),
    ("trending", "ranked-2"),
])
def test_ranked_feed_uses_selected_order_and_saves_returned_articles(
    postgres_client, postgres_connection, ranked_feed_articles, sort_by, first_article,
):
    response = postgres_client.post("/v1/news/feed", json={"sort_by": sort_by})

    assert response.status_code == 200
    body = response.json()
    assert len(body["items"]) == 20
    assert body["items"][0]["article_id"] == first_article
    assert [item["position"] for item in body["items"]] == list(range(1, 21))
    cursor = body["next_cursor"]
    assert cursor["sort_by"] == sort_by
    assert datetime.fromisoformat(cursor["snapshot_at"]) == ranked_feed_articles
    assert cursor["rank_position"] == 20
    assert cursor["returned_count"] == 20

    with postgres_connection.cursor() as cur:
        cur.execute(
            """
            SELECT impression_id, article_id, position
            FROM public.news_impressions
            WHERE request_id = %s
            ORDER BY position
            """,
            (body["request_id"],),
        )
        rows = cur.fetchall()
    assert len(rows) == 20
    for row, item in zip(rows, body["items"], strict=True):
        assert str(row["impression_id"]) == item["impression_id"]
        assert row["article_id"] == item["article_id"]
        assert row["position"] == item["position"]


def test_ranked_feed_keeps_snapshot_after_new_ranking_is_saved(
    postgres_client, postgres_connection, ranked_feed_articles,
):
    first = postgres_client.post("/v1/news/feed", json={"sort_by": "popular"})
    assert first.status_code == 200
    cursor = first.json()["next_cursor"]
    newer_snapshot = ranked_feed_articles + timedelta(minutes=5)
    with postgres_connection.cursor() as cur:
        cur.execute(
            "INSERT INTO public.news_ranking_snapshots(snapshot_at) VALUES (%s)",
            (newer_snapshot,),
        )
        cur.execute(
            """
            INSERT INTO public.news_rankings (
                snapshot_at, ranking_type, article_id, rank_position, score
            )
            VALUES (%s, 'popular', 'ranked-60', 1, 999)
            """,
            (newer_snapshot,),
        )

    second = postgres_client.post(
        "/v1/news/feed", json={"sort_by": "popular", "cursor": cursor},
    )
    assert second.status_code == 200
    body = second.json()
    assert [item["article_id"] for item in body["items"]] == [
        f"ranked-{i}" for i in range(21, 41)
    ]
    assert [item["position"] for item in body["items"]] == list(range(21, 41))
    assert datetime.fromisoformat(body["next_cursor"]["snapshot_at"]) == ranked_feed_articles
    assert body["next_cursor"]["rank_position"] == 40
    assert body["next_cursor"]["returned_count"] == 40

    last = postgres_client.post(
        "/v1/news/feed", json={"sort_by": "popular", "cursor": body["next_cursor"]},
    )
    assert last.status_code == 200
    assert [item["article_id"] for item in last.json()["items"]] == [
        f"ranked-{i}" for i in range(41, 61)
    ]
    assert last.json()["next_cursor"] is None

    refreshed = postgres_client.post("/v1/news/feed", json={"sort_by": "popular"})
    assert refreshed.status_code == 200
    assert [item["article_id"] for item in refreshed.json()["items"]] == ["ranked-60"]
    assert refreshed.json()["next_cursor"] is None


def test_ranked_feed_cursor_uses_stored_rank_with_category_filter(
    postgres_client, ranked_feed_articles,
):
    filters = {"sort_by": "popular", "category": "스포츠", "subcategory": "축구"}
    first = postgres_client.post("/v1/news/feed", json=filters)
    assert first.status_code == 200
    cursor = first.json()["next_cursor"]
    assert cursor["rank_position"] == 39
    assert cursor["returned_count"] == 20
    assert cursor["category"] == "스포츠"
    assert cursor["subcategory"] == "축구"

    second = postgres_client.post("/v1/news/feed", json={**filters, "cursor": cursor})
    assert second.status_code == 200
    body = second.json()
    assert [item["article_id"] for item in body["items"]] == [
        f"ranked-{i}" for i in range(41, 60, 2)
    ]
    assert [item["position"] for item in body["items"]] == list(range(21, 31))
    assert body["next_cursor"] is None


def test_ranked_feed_returns_empty_latest_snapshot_without_old_results(
    postgres_client, postgres_connection, ranked_feed_articles,
):
    postgres_connection.execute(
        "INSERT INTO public.news_ranking_snapshots(snapshot_at) VALUES (%s)",
        (ranked_feed_articles + timedelta(minutes=5),),
    )

    response = postgres_client.post("/v1/news/feed", json={"sort_by": "trending"})

    assert response.status_code == 200
    assert response.json()["items"] == []
    assert response.json()["next_cursor"] is None


def test_ranked_feed_returns_503_before_any_snapshot_is_ready(postgres_client):
    response = postgres_client.post("/v1/news/feed", json={"sort_by": "popular"})
    assert response.status_code == 503


def test_ranked_feed_returns_410_for_deleted_snapshot(
    postgres_client, postgres_connection, ranked_feed_articles,
):
    first = postgres_client.post("/v1/news/feed", json={"sort_by": "popular"})
    assert first.status_code == 200
    cursor = first.json()["next_cursor"]
    postgres_connection.execute(
        "DELETE FROM public.news_ranking_snapshots WHERE snapshot_at = %s",
        (ranked_feed_articles,),
    )

    response = postgres_client.post(
        "/v1/news/feed", json={"sort_by": "popular", "cursor": cursor},
    )
    assert response.status_code == 410
    assert "items" not in response.json()


@pytest.mark.parametrize("changes", [
    {"sort_by": "latest"},
    {"sort_by": "likes"},
    {"category": "스포츠"},
    {"subcategory": "축구"},
])
def test_feed_rejects_ranked_cursor_with_different_conditions(reader_client, changes):
    cursor = {
        "sort_by": "popular",
        "snapshot_at": "2026-11-30T13:00:00+09:00",
        "rank_position": 20,
        "returned_count": 20,
    }
    response = reader_client.post(
        "/v1/news/feed", json={"sort_by": "popular", "cursor": cursor, **changes},
    )
    assert response.status_code == 422


def test_ranked_feed_rejects_latest_cursor(reader_client):
    response = reader_client.post(
        "/v1/news/feed",
        json={
            "sort_by": "popular",
            "cursor": {
                "published_at": "2026-11-30T13:00:00+09:00",
                "article_id": "ranked-20",
                "returned_count": 20,
            },
        },
    )
    assert response.status_code == 422


def test_recommended_feed_is_unavailable_with_invalid_configuration(reader_client, monkeypatch):
    monkeypatch.setenv("RECOMMEND_API_BASE_URL", "invalid-url")
    response = reader_client.post("/v1/news/feed", json={"sort_by": "recommended"})
    assert response.status_code == 503


# ---------- 좋아요 ----------

def test_like_sets_like(reader_client, fake_db):
    # advisory lock, 기사 존재 확인, INSERT RETURNING, 이력 INSERT 순서
    conn = fake_db.set(results=[None, {"id": "a1"}, {"article_id": "a1"}, None])
    res = reader_client.put("/news/a1/like")

    assert res.status_code == 200
    assert res.json() == {"article_id": "a1", "is_liked": True, "changed": True}
    history_sql, history_params = conn.executed[3]
    assert "article_like_history" in history_sql
    assert history_params[3] == "like"


def test_unlike_when_already_unliked_is_unchanged(reader_client, fake_db):
    # DELETE RETURNING이 아무 행도 돌려주지 않으면 changed=False, 이력도 남기지 않음
    conn = fake_db.set(results=[None, {"id": "a1"}, None])
    res = reader_client.request("DELETE", "/news/a1/like")

    assert res.json() == {"article_id": "a1", "is_liked": False, "changed": False}
    assert len(conn.executed) == 3


def test_like_returns_404_for_missing_article(reader_client, fake_db):
    fake_db.set(results=[None, None])
    res = reader_client.put("/news/nope/like")
    assert res.status_code == 404


def test_like_returns_503_on_db_error(reader_client, fake_db):
    fake_db.set(error=psycopg.OperationalError("boom"))
    res = reader_client.put("/news/a1/like")
    assert res.status_code == 503


# ---------- 사용자·카테고리 ----------

def test_create_anonymous_user_returns_uuid7_and_reuses_cookie(client):
    response = client.post("/user/anonymous")
    reader_id = response.json()["reader_id"]
    assert UUID(reader_id).version == 7
    assert response.headers["cache-control"] == "no-store"
    cookie_header = response.headers["set-cookie"]
    assert "news_reader=" in cookie_header
    assert "HttpOnly" in cookie_header
    assert "Secure" in cookie_header
    assert "SameSite=lax" in cookie_header

    assert client.post("/user/anonymous").json() == {"reader_id": reader_id}


def test_feed_rejects_missing_or_tampered_reader_cookie(client):
    assert client.post("/v1/news/feed", json={}).status_code == 401

    issued = client.post("/user/anonymous")
    payload, signature = issued.cookies["news_reader"].rsplit(".", 1)
    replacement = "A" if signature[0] != "A" else "B"
    tampered = f"{payload}.{replacement}{signature[1:]}"
    client.cookies.clear()

    response = client.post(
        "/v1/news/feed", json={}, headers={"Cookie": f"news_reader={tampered}"}
    )
    assert response.status_code == 401


def test_feed_rejects_expired_reader_cookie(client, monkeypatch):
    with monkeypatch.context() as expired_time:
        expired_time.setattr(TimestampSigner, "get_timestamp", lambda self: 0)
        assert client.post("/user/anonymous").status_code == 200

    assert client.post("/v1/news/feed", json={}).status_code == 401


def test_like_uses_reader_id_from_cookie(reader_client, fake_db):
    reader_id = reader_client.post("/user/anonymous").json()["reader_id"]
    conn = fake_db.set(results=[None, {"id": "a1"}, {"article_id": "a1"}, None])

    response = reader_client.put("/news/a1/like", json={"reader_id": "another-reader"})

    assert response.status_code == 200
    assert conn.executed[2][1] == (reader_id, "a1")


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
def test_like_requires_reader_cookie(client, fake_db, method):
    conn = fake_db.set()
    response = client.request(method, "/news/a1/like")

    assert response.status_code == 401
    assert conn.executed == []


def test_category_list(client, fake_db):
    fake_db.set(results=[[{"category": "경제"}, {"category": "정치"}]])
    res = client.post("/category")
    assert res.json() == {"category_list": ["경제", "정치"]}


def test_subcategory_list(client, fake_db):
    conn = fake_db.set(results=[[{"subcategory": "증권"}, {"subcategory": "부동산"}]])
    res = client.post("/subcategory", json={"category": "경제"})

    assert res.json() == {"sub_category_list": ["증권", "부동산"]}
    assert conn.executed[0][1] == ("경제",)


@pytest.mark.parametrize("path, body", [
    ("/category", None),
    ("/subcategory", {"category": "경제"}),
])
def test_category_lookup_returns_503_on_db_error(client, fake_db, path, body):
    fake_db.set(error=psycopg.OperationalError("query failed"))

    response = client.post(path, json=body)

    assert response.status_code == 503


def test_subcategory_list_is_sorted_and_distinct(postgres_client, postgres_connection):
    published_at = "2026-11-10T09:00:00Z"
    insert_articles(postgres_connection, [
        ("subcategory-z", "Z 기사", "경제", "Zeta", published_at),
        ("subcategory-a", "A 기사", "경제", "Alpha", published_at),
        ("subcategory-a2", "다른 A 기사", "경제", "Alpha", published_at),
        ("subcategory-null", "소분류 없는 기사", "경제", None, published_at),
        ("subcategory-other", "다른 카테고리 기사", "스포츠", "Beta", published_at),
    ])

    response = postgres_client.post("/subcategory", json={"category": "경제"})

    assert response.status_code == 200
    assert response.json() == {"sub_category_list": ["Alpha", "Zeta"]}


def test_subcategory_requires_category(client):
    assert client.post("/subcategory", json={"category": ""}).status_code == 422
