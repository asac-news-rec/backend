"""FastAPI와 테스트용 임시 PostgreSQL을 사용하는 테스트의 공용 도구."""

import os
import secrets
from collections import deque
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from app import main
from app.feed_cache import FeedPageCache
from app.services import categories, feed, health, likes, news
from generate.load_postgres import ensure_schema
from tests.helpers import insert_articles


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self._last = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.conn.executed.append((" ".join(sql.split()), params))
        if self.conn.error is not None:
            raise self.conn.error
        # 미리 넣어 둔 결과를 execute 순서대로 하나씩 꺼낸다.
        self._last = self.conn.results.popleft() if self.conn.results else None
        return self

    def fetchall(self):
        return list(self._last or [])

    def fetchone(self):
        if isinstance(self._last, list):
            return self._last[0] if self._last else None
        return self._last

    def executemany(self, sql, params_seq):
        for params in params_seq:
            self.conn.executed.append(
                (" ".join(sql.split()), params)
            )

            if self.conn.error is not None:
                raise self.conn.error


class FakeConnection:
    """psycopg.Connection 대용. results에는 execute 호출 순서대로 돌려줄 결과를 넣는다."""

    def __init__(self, results=None, error=None):
        self.results = deque(results or [])
        self.error = error
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return FakeCursor(self)

    def execute(self, sql, params=None):
        return self.cursor().execute(sql, params)


@pytest.fixture
def fake_db(monkeypatch):
    """일반 피드와 추천 피드의 DB 연결을 FakeConnection으로 바꾼다."""

    state = {"conn": FakeConnection(), "connect_error": None}

    def fake_connect():
        if state["connect_error"] is not None:
            raise state["connect_error"]
        return state["conn"]

    for service in (categories, feed, health, likes, news):
        monkeypatch.setattr(service, "connect", fake_connect)
    # 실제 DB를 쓰지 않는 API 검사에서는 시작 시 연결 준비도 대체합니다.
    monkeypatch.setattr(main, "database_pool", nullcontext)

    class Controller:
        def set(self, results=None, error=None):
            state["conn"] = FakeConnection(results, error)
            return state["conn"]

        def fail_connect(self, message="connection refused"):
            state["connect_error"] = psycopg.OperationalError(message)

    return Controller()


@pytest.fixture
def reader_cookie_settings(monkeypatch):
    monkeypatch.setenv("READER_COOKIE_SECRET", secrets.token_urlsafe(32))
    monkeypatch.setenv("READER_COOKIE_SECURE", "true")
    # 기존 계약 검사는 원래 DB 경로를 사용하고, 캐시 검사는 명시적으로 활성화합니다.
    monkeypatch.setenv("FEED_CACHE_ENABLED", "false")
    return "https://testserver"


@pytest.fixture
def client(fake_db, reader_cookie_settings):
    with TestClient(main.app, base_url=reader_cookie_settings) as test_client:
        yield test_client


@pytest.fixture
def reader_client(client):
    response = client.post("/user/anonymous")
    assert response.status_code == 200
    return client


@pytest.fixture
def postgres_test_dsn():
    dsn = os.environ.get("POSTGRES_TEST_DSN")
    if not dsn:
        pytest.skip("Set POSTGRES_TEST_DSN to run the PostgreSQL integration test")
    return dsn


@pytest.fixture
def postgres_connection(postgres_test_dsn):
    with psycopg.connect(postgres_test_dsn, row_factory=dict_row) as connection:
        # 테스트마다 스키마와 데이터를 준비하고 끝나면 롤백한다.
        with connection.transaction(force_rollback=True):
            with connection.cursor() as cursor:
                ensure_schema(cursor)
                # 테스트 DB에 로그 테이블 준비
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS public.news_impressions (
                        impression_id UUID PRIMARY KEY,
                        request_id UUID NOT NULL,
                        reader_id TEXT NOT NULL,
                        article_id TEXT NOT NULL,
                        position INTEGER NOT NULL CHECK (position > 0),
                        served_at TIMESTAMPTZ NOT NULL,
                        score DOUBLE PRECISION,
                        model_version TEXT,
                        features_as_of TIMESTAMPTZ
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS public.news_ranking_snapshots (
                        snapshot_at TIMESTAMPTZ PRIMARY KEY,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS public.news_rankings (
                        snapshot_at TIMESTAMPTZ NOT NULL
                            REFERENCES public.news_ranking_snapshots(snapshot_at)
                            ON DELETE CASCADE,
                        ranking_type TEXT NOT NULL
                            CHECK (ranking_type IN ('popular', 'likes', 'trending')),
                        article_id TEXT NOT NULL,
                        rank_position BIGINT NOT NULL CHECK (rank_position > 0),
                        score BIGINT NOT NULL CHECK (score >= 0),
                        PRIMARY KEY (snapshot_at, ranking_type, rank_position),
                        UNIQUE (snapshot_at, ranking_type, article_id)
                    )
                    """
                )
            yield connection


@pytest.fixture
def feed_filter_articles(postgres_connection):
    insert_articles(postgres_connection, [
        ("stock-old", "이전 증권 기사", "경제", "증권", "2026-11-09T01:00:00Z"),
        ("stock-new", "최신 증권 기사", "경제", "증권", "2026-11-10T01:00:00Z"),
        ("estate", "부동산 기사", "경제", "부동산", "2026-11-11T01:00:00Z"),
        ("politics", "다른 대분류 기사", "정치", "증권", "2026-11-12T01:00:00Z"),
    ])


@pytest.fixture
def postgres_client(postgres_connection, monkeypatch, reader_cookie_settings):
    # API가 아직 커밋하지 않은 테스트 기사를 읽도록 fixture의 연결을 넘긴다.
    # 연결과 트랜잭션의 종료는 postgres_connection이 맡는다.
    for service in (categories, feed, health, likes, news):
        monkeypatch.setattr(service, "connect", lambda: nullcontext(postgres_connection))
    # 이 fixture는 준비된 연결을 쓰며, 실제 풀은 pooled_client에서 검증합니다.
    monkeypatch.setattr(main, "database_pool", nullcontext)
    with TestClient(main.app, base_url=reader_cookie_settings) as test_client:
        response = test_client.post("/user/anonymous")
        assert response.status_code == 200
        yield test_client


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


@pytest.fixture
def cache_clock(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(
        main, "FeedPageCache",
        lambda **settings: FeedPageCache(**settings, timer=lambda: clock[0]),
    )
    return clock


@pytest.fixture
def cached_client(fake_db, reader_cookie_settings, cache_clock, monkeypatch):
    monkeypatch.setenv("FEED_CACHE_ENABLED", "true")
    with TestClient(main.app, base_url=reader_cookie_settings) as client:
        client.post("/v1/user/anonymous")
        yield client


@pytest.fixture
def cached_postgres_client(postgres_connection, reader_cookie_settings, cache_clock, monkeypatch):
    monkeypatch.setenv("FEED_CACHE_ENABLED", "true")
    for service in (categories, feed, health, likes, news):
        monkeypatch.setattr(service, "connect", lambda: nullcontext(postgres_connection))
    monkeypatch.setattr(main, "database_pool", nullcontext)
    with TestClient(main.app, base_url=reader_cookie_settings) as client:
        client.post("/v1/user/anonymous")
        yield client
